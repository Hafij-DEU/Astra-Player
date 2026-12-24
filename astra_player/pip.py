"""Picture-in-picture: a small borderless window that shows the same video.

The video paintable from gtk4paintablesink is shared, so nothing is decoded
twice. Wayland does not let an app place itself above other windows, so the
window explains how to pin it (Alt+Space › Always on Top) the first time.
"""

import time

from gi.repository import Gdk, GLib, Graphene, Gtk

from .i18n import tr

from .playlist import fmt_time

# Own provider, one level above the look CSS (APPLICATION + 1), so no glass
# style can turn these white-on-dark controls into light-on-video ones.
PIP_CSS = """
.pip-window { background-color: #000000; }
.pip-window .pip-panel { background-color: alpha(#000000, 0.62); border-radius: 14px;
  padding: 4px 10px 6px 10px; }
.pip-window button.pip-btn { min-width: 36px; min-height: 36px; padding: 0; border-radius: 999px;
  border: none; box-shadow: none; background-image: none; color: #ffffff;
  background-color: alpha(#000000, 0.75); }
.pip-window .pip-panel button.pip-btn { background-color: transparent; }
.pip-window button.pip-btn:hover, .pip-window .pip-panel button.pip-btn:hover {
  background-color: alpha(#ffffff, 0.18); }
.pip-window button.pip-btn image, .pip-window button.pip-btn label { color: #ffffff; }
.pip-window button.pip-btn.play { background-color: #ffffff; }
.pip-window button.pip-btn.play image { color: #141416; }
.pip-window .pip-time { color: #ffffff; font-size: 9pt; }
.pip-window scale.pip-seek { padding: 6px 0; min-height: 10px; }
.pip-window scale.pip-seek trough { background-color: alpha(#ffffff, 0.28); min-height: 4px;
  border-radius: 99px; }
.pip-window scale.pip-seek highlight { background-color: #ffffff; background-image: none;
  border-radius: 99px; }
.pip-window scale.pip-seek slider { min-width: 12px; min-height: 12px; margin: -5px;
  background-color: #ffffff; box-shadow: none; border: none; }
.pip-window .pip-grip { color: alpha(#ffffff, 0.8); background-color: alpha(#000000, 0.5);
  border-radius: 6px; padding: 3px; -gtk-icon-transform: rotate(-45deg); }
.pip-window .pip-hint { font-size: 10.5pt; }
"""
_css_loaded = False

MIN_SIZE = (320, 180)   # smallest size the controls still fit in
EDGE = 8                # px band along each side that resizes the window
# (near left, near right, near top, near bottom) -> Gdk.SurfaceEdge
_EDGES = {(1, 0, 1, 0): "NORTH_WEST", (0, 1, 1, 0): "NORTH_EAST",
          (1, 0, 0, 1): "SOUTH_WEST", (0, 1, 0, 1): "SOUTH_EAST",
          (1, 0, 0, 0): "WEST", (0, 1, 0, 0): "EAST", (0, 0, 1, 0): "NORTH", (0, 0, 0, 1): "SOUTH"}
_CURSORS = {"NORTH_WEST": "nw-resize", "NORTH_EAST": "ne-resize", "SOUTH_WEST": "sw-resize",
            "SOUTH_EAST": "se-resize", "WEST": "w-resize", "EAST": "e-resize",
            "NORTH": "n-resize", "SOUTH": "s-resize"}


def _load_css():
    global _css_loaded
    if _css_loaded:
        return
    provider = Gtk.CssProvider()
    provider.load_from_string(PIP_CSS)
    Gtk.StyleContext.add_provider_for_display(Gdk.Display.get_default(), provider,
                                              Gtk.STYLE_PROVIDER_PRIORITY_APPLICATION + 2)
    _css_loaded = True


class PipWindow(Gtk.Window):
    def __init__(self, player):
        super().__init__(application=player.app, title=tr("Reefora Player — Picture in picture"),
                         decorated=False, resizable=True, default_width=480, default_height=270,
                         css_classes=["pip-window"])
        _load_css()
        # Smallest size the controls still fit in (16:9); the window cannot be
        # resized below it.
        self.set_size_request(*MIN_SIZE)
        self._size = self.get_default_size()   # last window size, to see which side moved
        self._fit_id = 0
        self._resize_ids = [self.connect("notify::default-width", self._on_resized),
                            self.connect("notify::default-height", self._on_resized)]
        self.player = player
        self._hide_id = 0
        self._user_seek_until = 0.0

        picture = Gtk.Picture(paintable=player.engine.paintable, can_shrink=True,
                              content_fit=Gtk.ContentFit.CONTAIN, hexpand=True, vexpand=True)
        overlay = Gtk.Overlay(css_classes=["video-area"])
        overlay.set_child(picture)

        def button(icon, tip, cb, *extra):
            b = Gtk.Button(icon_name=icon, tooltip_text=tip, focus_on_click=False,
                           css_classes=["circular", "pip-btn", *extra])
            b.connect("clicked", lambda _b: cb())
            return b

        # bottom panel: seek bar over previous / back / play / forward / next
        self.pos_label = Gtk.Label(label="00:00", css_classes=["pip-time", "numeric"])
        self.dur_label = Gtk.Label(label="00:00", css_classes=["pip-time", "numeric"])
        self.seek = Gtk.Scale.new_with_range(Gtk.Orientation.HORIZONTAL, 0, 1, 1)
        self.seek.set_hexpand(True)
        self.seek.set_draw_value(False)
        self.seek.set_focusable(False)
        self.seek.add_css_class("pip-seek")
        self.seek.connect("change-value", self._on_seek)
        seek_row = Gtk.Box(spacing=8)
        seek_row.append(self.pos_label)
        seek_row.append(self.seek)
        seek_row.append(self.dur_label)
        self.play_btn = button("media-playback-pause-symbolic", "Play / pause (Space)",
                               player.engine.toggle, "play")
        buttons = Gtk.Box(spacing=4, halign=Gtk.Align.CENTER)
        buttons.append(button("media-skip-backward-symbolic", "Previous video (Page Up)",
                              lambda: player.step_playlist(-1)))
        buttons.append(button("media-seek-backward-symbolic", "Back 10 s", lambda: player.seek_by(-10)))
        buttons.append(self.play_btn)
        buttons.append(button("media-seek-forward-symbolic", "Forward 10 s", lambda: player.seek_by(10)))
        buttons.append(button("media-skip-forward-symbolic", "Next video (Page Down)",
                              lambda: player.step_playlist(1)))
        bar = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=2, valign=Gtk.Align.END,
                      margin_start=10, margin_end=34, margin_bottom=8, css_classes=["pip-panel"])
        bar.append(seek_row)
        bar.append(buttons)
        top = Gtk.Box(spacing=6, halign=Gtk.Align.END, valign=Gtk.Align.START,
                      margin_top=8, margin_end=8)
        # "back to the window" uses the dock's PiP icon (the same button turns
        # PiP on there); Enter / F11 still go straight to fullscreen (_on_key)
        top.append(button("astra-pip-symbolic", "Leave picture in picture: back to the full window "
                          "(Esc, double-click)",
                          player.leave_pip))
        top.append(button("window-close-symbolic", "Pause and close picture in picture", self._close_all))
        grip = Gtk.Image(icon_name="list-drag-handle-symbolic", halign=Gtk.Align.END,
                         valign=Gtk.Align.END, margin_end=4, margin_bottom=4,
                         css_classes=["pip-grip"], tooltip_text=tr("Drag to resize"),
                         cursor=Gdk.Cursor.new_from_name("se-resize", None))
        self.controls = [bar, top, grip]
        for w in self.controls:
            overlay.add_overlay(w)
        self.hint = Gtk.Label(css_classes=["osd", "pip-hint"], wrap=True, visible=False,
                              justify=Gtk.Justification.CENTER, halign=Gtk.Align.CENTER,
                              valign=Gtk.Align.CENTER, margin_start=24, margin_end=24,
                              can_target=False)
        overlay.add_overlay(self.hint)
        self.set_child(overlay)

        # The gestures sit on the picture only, so presses on the buttons stay clicks.
        # Drag the video to move the window, double-click it to go back, drag the grip to resize.
        self._moving = False
        drag = Gtk.GestureDrag(button=1)
        drag.connect("drag-begin", lambda *_: setattr(self, "_moving", False))
        drag.connect("drag-update", self._on_drag)
        picture.add_controller(drag)
        dbl = Gtk.GestureClick(button=1)
        dbl.connect("pressed", lambda _g, n, _x, _y: self.player.leave_pip() if n == 2 else None)
        picture.add_controller(dbl)
        resize = Gtk.GestureClick(button=1)
        resize.connect("pressed", self._on_grip)
        grip.add_controller(resize)
        # Every side and corner resizes too: a capture-phase press near an edge
        # starts the compositor resize before the buttons or the move drag see it.
        edges = Gtk.GestureClick(button=1, propagation_phase=Gtk.PropagationPhase.CAPTURE)
        edges.connect("pressed", self._on_edge_press)
        overlay.add_controller(edges)
        edge_motion = Gtk.EventControllerMotion()
        edge_motion.connect("motion", lambda _c, x, y: self.set_cursor_from_name(
            _CURSORS.get(self._edge_at(x, y))))
        edge_motion.connect("leave", lambda *_: self.set_cursor(None))
        overlay.add_controller(edge_motion)

        motion = Gtk.EventControllerMotion()
        motion.connect("motion", lambda *_: self._show_controls())
        motion.connect("enter", lambda *_: self._show_controls())
        self.add_controller(motion)
        keys = Gtk.EventControllerKey()
        keys.connect("key-pressed", self._on_key)
        self.add_controller(keys)
        scroll = Gtk.EventControllerScroll(flags=Gtk.EventControllerScrollFlags.VERTICAL)
        scroll.connect("scroll", lambda _c, _dx, dy: player.change_volume(-0.05 if dy > 0 else 0.05) or True)
        overlay.add_controller(scroll)

        self.connect("close-request", self._on_close_request)
        self._state_id = player.engine.connect("state-changed", self._on_state)
        self._on_state(player.engine, player.engine.playing)
        self._tick_id = GLib.timeout_add(250, self._tick)
        self._tick()
        self._show_controls(4000)

    def show_hint(self, text, ms=6000):
        self.hint.set_label(text)
        self.hint.set_visible(True)
        GLib.timeout_add(ms, lambda: self.hint.set_visible(False) or False)

    def _on_state(self, _engine, playing):
        self.play_btn.set_icon_name("media-playback-pause-symbolic" if playing else "media-playback-start-symbolic")

    def _event_info(self, gesture):
        surface = self.get_surface()
        device = gesture.get_current_event_device() or gesture.get_device()
        event = gesture.get_current_event()
        ts = event.get_time() if event else Gdk.CURRENT_TIME
        return (surface if isinstance(surface, Gdk.Toplevel) else None), device, ts

    def _on_drag(self, gesture, dx, dy):
        if self._moving or dx * dx + dy * dy < 25:
            return
        surface, device, ts = self._event_info(gesture)
        if surface is None or device is None:
            return
        self._moving = True
        ok, x, y = gesture.get_start_point()
        point = self.get_child().compute_point(self, Graphene.Point().init(x, y))
        px, py = (point[1].x, point[1].y) if isinstance(point, tuple) else (x, y)
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        surface.begin_move(device, 1, px, py, ts)

    def _on_grip(self, gesture, _n, _x, _y):
        surface, device, ts = self._event_info(gesture)
        if surface is None or device is None:
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        surface.begin_resize(Gdk.SurfaceEdge.SOUTH_EAST, device, 1,
                             self.get_width() - 4, self.get_height() - 4, ts)

    def _edge_at(self, x, y):
        """Name of the Gdk.SurfaceEdge under (x, y), or None away from the edges."""
        w, h = self.get_width(), self.get_height()
        return _EDGES.get((int(x < EDGE), int(x > w - EDGE), int(y < EDGE), int(y > h - EDGE)))

    def _on_edge_press(self, gesture, _n, x, y):
        edge = self._edge_at(x, y)
        if edge is None:
            return
        surface, device, ts = self._event_info(gesture)
        if surface is None or device is None:
            return
        gesture.set_state(Gtk.EventSequenceState.CLAIMED)
        surface.begin_resize(getattr(Gdk.SurfaceEdge, edge), device, 1, x, y, ts)

    # Wayland has no aspect-ratio hint, so after each resize the window is
    # brought back to the video's shape, following the side the user moved.
    # GTK keeps default-width/height in step with the real size, so their
    # notify signals report every resize (no vfunc override needed).
    def _on_resized(self, *_args):
        size = self.get_default_size()
        if size == self._size:
            return
        prev, self._size = self._size, size
        if self._fit_id:
            GLib.source_remove(self._fit_id)
        self._fit_id = GLib.timeout_add(250, self._fit_aspect, prev)

    def _fit_aspect(self, prev):
        self._fit_id = 0
        ratio = self.player.engine.paintable.get_intrinsic_aspect_ratio() or 16 / 9
        w, h = self._size
        if abs(w - prev[0]) >= abs(h - prev[1]):
            h = round(w / ratio)
        else:
            w = round(h * ratio)
        scale = max(MIN_SIZE[0] / w, MIN_SIZE[1] / h, 1)
        w, h = round(w * scale), round(h * scale)
        if abs(w - self._size[0]) > 2 or abs(h - self._size[1]) > 2:
            self.set_default_size(w, h)
        return False

    def _to_fullscreen(self):
        player = self.player
        player.leave_pip()
        GLib.idle_add(lambda: player.fullscreen() or False)

    def _on_key(self, _ctrl, keyval, _code, _state):
        name = (Gdk.keyval_name(keyval) or "").lower()
        if name == "escape":
            self.player.leave_pip()
        elif name in ("return", "kp_enter", "f11"):
            self._to_fullscreen()
        elif name == "space":
            self.player.engine.toggle()
        elif name == "left":
            self.player.seek_by(-5)
        elif name == "right":
            self.player.seek_by(5)
        elif name == "page_up":
            self.player.step_playlist(-1)
        elif name == "page_down":
            self.player.step_playlist(1)
        else:
            return False
        return True

    def _tick(self):
        """Keep the seek bar and times in step with playback."""
        e = self.player.engine
        dur = e.duration() if e.uri else None
        pos = e.position() if e.uri else None
        if dur:
            if abs(self.seek.get_adjustment().get_upper() - dur) > 0.5:
                self.seek.set_range(0, dur)
            self.dur_label.set_label(fmt_time(dur))
        if pos is not None and time.monotonic() > self._user_seek_until:
            self.seek.set_value(pos)
            self.pos_label.set_label(fmt_time(pos))
        return True

    def _on_seek(self, _scale, _scroll, value):
        if not self.player.engine.uri:
            return True
        self._user_seek_until = time.monotonic() + 0.4
        self.pos_label.set_label(fmt_time(value))
        self.player.engine.seek(value, accurate=False)
        self._show_controls()
        return False

    def _show_controls(self, ms=2500):
        for w in self.controls:
            w.set_visible(True)
        if self._hide_id:
            GLib.source_remove(self._hide_id)
        self._hide_id = GLib.timeout_add(ms, self._hide_controls)

    def _hide_controls(self):
        self._hide_id = 0
        for w in self.controls:
            w.set_visible(False)
        return False

    def _close_all(self):
        self.player.engine.pause()
        self.player.leave_pip()

    def _on_close_request(self, *_args):
        self.player.leave_pip(from_close=True)
        return False

    def dispose_handlers(self):
        if self._state_id:
            self.player.engine.disconnect(self._state_id)
            self._state_id = 0
        if self._hide_id:
            GLib.source_remove(self._hide_id)
            self._hide_id = 0
        if self._tick_id:
            GLib.source_remove(self._tick_id)
            self._tick_id = 0
        # closing changes the size too; no fit may be queued on a dead window
        for hid in self._resize_ids:
            self.disconnect(hid)
        self._resize_ids = []
        if self._fit_id:
            GLib.source_remove(self._fit_id)
            self._fit_id = 0

"""The window around the players: tabs, and up to four players side by side in a tab.

Every video has its own PlayerView (window.py) with its own playlist, menus and
controls. A tab holds a Page; a Page holds one PlayerView or nested Gtk.Paned.
"""

from gi.repository import Adw, Gio, GLib, Gtk

from .i18n import tr
from .window import ACCELS, PlayerView

MAX_PANES = 4


class Page(Adw.Bin):
    """Content of one tab."""

    def __init__(self, view):
        super().__init__(child=view)
        self.active = view
        self.solo = None  # the only player shown while it is fullscreen

    @property
    def views(self):
        """The players of this tab, left to right and top to bottom."""
        found, stack = [], [self.get_child()]
        while stack:
            widget = stack.pop()
            if isinstance(widget, Gtk.Paned):
                stack += [widget.get_end_child(), widget.get_start_child()]
            elif widget is not None:
                found.append(widget)
        return found

    def _replace(self, old, new):
        parent = old.get_parent()
        if parent is self:
            self.set_child(new)
        elif parent.get_start_child() is old:
            parent.set_start_child(new)
        else:
            parent.set_end_child(new)

    def split(self, view, other, orientation):
        """Put `other` to the right of `view`, or below it."""
        paned = Gtk.Paned(orientation=orientation, wide_handle=True, resize_start_child=True,
                          resize_end_child=True, shrink_start_child=False, shrink_end_child=False)
        self._replace(view, paned)
        paned.set_start_child(view)
        paned.set_end_child(other)

        def halve(widget, _clock):
            size = widget.get_width() if orientation == Gtk.Orientation.HORIZONTAL else widget.get_height()
            if size <= 0:
                return True
            widget.set_position(size // 2)
            return False

        paned.add_tick_callback(halve)

    def remove(self, view):
        paned = view.get_parent()
        sibling = paned.get_end_child() if paned.get_start_child() is view else paned.get_start_child()
        paned.set_start_child(None)
        paned.set_end_child(None)
        self._replace(paned, sibling)
        if self.active is view:
            self.active = self.views[0]

    def show_only(self, view):
        """Hide the panes around `view`; None shows them all again."""
        self.solo = view

        def update(widget):
            if isinstance(widget, Gtk.Paned):
                shown = [update(widget.get_start_child()), update(widget.get_end_child())]
                widget.set_visible(any(shown))
                return any(shown)
            shown = widget.pip is None and view in (None, widget)
            widget.set_visible(shown)
            return shown

        update(self.get_child())

    def corner(self, end):
        """The player in the top corner, where the window buttons belong."""
        widget = self.get_child()
        while isinstance(widget, Gtk.Paned):
            first, last = widget.get_start_child(), widget.get_end_child()
            if end and widget.get_orientation() == Gtk.Orientation.HORIZONTAL:
                first, last = last, first
            widget = first if first.get_visible() else last
        return widget


class MainWindow(Adw.ApplicationWindow):
    def __init__(self, app, view=None):
        super().__init__(application=app, title="Reefora Player", default_width=1100, default_height=660)
        self.app = app
        self._closing = False
        self.tabs = Adw.TabView(hexpand=True, vexpand=True)
        self.bar = Adw.TabBar(view=self.tabs, autohide=False, hexpand=True)
        self.new_tab_btn = Gtk.Button(icon_name="tab-new-symbolic", css_classes=["flat"], focus_on_click=False)
        self.new_tab_btn.connect("clicked", lambda _b: self.new_tab())
        self.bar.set_end_action_widget(self.new_tab_btn)
        strip = Gtk.Box(css_classes=["tab-strip"])
        strip.append(Gtk.WindowControls(side=Gtk.PackType.START, valign=Gtk.Align.CENTER))
        strip.append(self.bar)
        strip.append(Gtk.WindowControls(side=Gtk.PackType.END, valign=Gtk.Align.CENTER, margin_end=6))
        self.strip = Gtk.WindowHandle(child=strip, visible=False)
        box = Gtk.Box(orientation=Gtk.Orientation.VERTICAL)
        box.append(self.strip)
        box.append(self.tabs)
        self.set_content(box)

        self.tabs.connect("close-page", self._on_close_page)
        self.tabs.connect("create-window", lambda _tabs: self._window_for_dragged_tab())
        self.tabs.connect("page-attached", lambda *_: self.sync())
        self.tabs.connect("page-detached", self._on_page_detached)
        self.tabs.connect("notify::selected-page", lambda *_: self._on_page_selected())
        self.connect("notify::fullscreened", self._on_fullscreen_changed)
        self.connect("notify::is-active", lambda *_: self.is_active() and self._activate_current())
        self.connect("close-request", self._on_close)

        # Keys go to the active player, wherever the focus is.
        keys = Gtk.EventControllerKey(propagation_phase=Gtk.PropagationPhase.CAPTURE)
        keys.connect("key-pressed", lambda *args: bool(self.active) and self.active._on_key(*args))
        self.add_controller(keys)
        for accel, name in ACCELS:
            app.set_accels_for_action(name, [accel])
            if name.startswith("win."):
                action = Gio.SimpleAction.new(name[4:], None)
                action.connect("activate", lambda _a, _p, n=name: self.active and self.active.activate_action(n, None))
                self.add_action(action)
        self.retranslate()
        if view is not None:
            self.add_view(view)

    # ------------------------------------------------------------- lookups

    @property
    def pages(self):
        return [self.tabs.get_nth_page(i).get_child() for i in range(self.tabs.get_n_pages())]

    @property
    def page(self):
        selected = self.tabs.get_selected_page()
        return selected.get_child() if selected else None

    @property
    def active(self):
        return self.page.active if self.page else None

    @property
    def views(self):
        return [view for page in self.pages for view in page.views]

    def retranslate(self):
        self.new_tab_btn.set_tooltip_text(tr("New tab (Ctrl+T)"))

    # ------------------------------------------------------ adding players

    def add_view(self, view, select=True):
        tab = self.tabs.append(Page(view))
        tab.set_title(view.title)
        if select:
            self.tabs.set_selected_page(tab)
        self.sync()
        return view

    def new_tab(self, select=True):
        return self.add_view(PlayerView(self.app), select)

    def split(self, view, orientation):
        """A new, empty player beside `view`; None when the tab is full."""
        page = view.page
        if len(page.views) >= MAX_PANES:
            view.toast(tr("A tab can show {0} videos").format(MAX_PANES))
            return None
        if self.is_fullscreen():
            page.show_only(None)
        other = PlayerView(self.app)
        page.split(view, other, orientation)
        page.active = other
        self.sync()
        self.app.set_active(other)
        return other

    def add_beside(self, view):
        """One more player in the tab of `view`: two side by side, then a 2 × 2 grid."""
        views = view.page.views
        if len(views) == 1:
            return self.split(views[0], Gtk.Orientation.HORIZONTAL)
        largest = max(views, key=lambda v: v.get_width() * v.get_height())
        # Panes made a moment ago have no size yet: divide the columns in turn.
        columns = [v for v in views if not (isinstance(v.get_parent(), Gtk.Paned)
                                            and v.get_parent().get_orientation() == Gtk.Orientation.VERTICAL)]
        return self.split(columns[0] if columns else largest, Gtk.Orientation.VERTICAL)

    # ----------------------------------------------------- closing players

    def close_view(self, view):
        page = view.page
        if len(page.views) > 1:
            self.leave_fullscreen()
            page.remove(view)
            view.shutdown()
            self.sync()
            self.app.set_active(page.active)
        elif self.tabs.get_n_pages() > 1:
            self.tabs.close_page(self.tabs.get_page(page))
        else:
            self.close()

    def _on_close_page(self, tabs, tab):
        for view in tab.get_child().views:
            view.shutdown()
        tabs.close_page_finish(tab, True)
        return True  # Gdk.EVENT_STOP: closed here

    def _on_page_detached(self, *_args):
        if self._closing:
            return
        if self.tabs.get_n_pages() == 0:
            # Its last tab was dragged to another window or closed.
            GLib.idle_add(lambda: self.close() and False)
            return
        self.sync()

    def _window_for_dragged_tab(self):
        window = MainWindow(self.app)
        window.present()
        return window.tabs

    def _on_close(self, *_args):
        self._closing = True
        for view in self.views:
            view.shutdown()
        return False

    # ------------------------------------------------------------- display

    def _activate_current(self):
        if self.active is not None and not self._closing:
            self.app.set_active(self.active)

    def _on_page_selected(self):
        if self._closing:
            return
        self.sync()
        if self.active is not None:
            self.set_title(self.active.window_title)
            self._activate_current()

    def show_fullscreen(self, view=None):
        """Fullscreen for one player, or for the whole split when `view` is None."""
        if self.page is not None:
            self.page.show_only(view if len(self.page.views) > 1 else None)
        self.sync()
        self.fullscreen()

    def leave_fullscreen(self):
        for page in self.pages:
            page.show_only(None)
        self.unfullscreen()
        self.sync()

    def _on_fullscreen_changed(self, *_args):
        if not self.is_fullscreen():
            for page in self.pages:  # the desktop can end fullscreen too
                page.show_only(None)
        self.sync()
        for view in self.views:
            view._on_fullscreen_changed()

    def sync(self):
        """Tab strip, window buttons and pane marks for what is shown now."""
        if self._closing:
            return
        strip = self.tabs.get_n_pages() > 1 and not self.is_fullscreen()
        self.strip.set_visible(strip)
        for page in self.pages:
            views = page.views
            first, last = page.corner(False), page.corner(True)
            for view in views:
                view.header.set_show_start_title_buttons(not strip and view is first)
                view.header.set_show_end_title_buttons(not strip and view is last)
                view.mark_pane(len(views) > 1 and page.solo is None, view is page.active)

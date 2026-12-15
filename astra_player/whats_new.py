"""Offline release notes shown after updates."""
import json
import time
from pathlib import Path

from gi.repository import Gtk, GLib

from .i18n import tr


def show(parent, first_seen):
    releases = json.loads((Path(__file__).parent / "changelog.json").read_text(encoding="utf-8"))[:4]
    dialog = Gtk.Window(title=tr("What’s new"), transient_for=parent, modal=True, default_width=480, default_height=520)
    outer = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    outer.set_margin_top(18)
    outer.set_margin_bottom(18)
    outer.set_margin_start(18)
    outer.set_margin_end(18)
    scroll = Gtk.ScrolledWindow(vexpand=True, hscrollbar_policy=Gtk.PolicyType.NEVER)
    cards = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=12)
    for index, release in enumerate(releases):
        card = Gtk.Expander(label=f"{release['version']}  ·  {release['date']}", expanded=index == 0)
        card.add_css_class("card")
        changes = Gtk.Box(orientation=Gtk.Orientation.VERTICAL, spacing=8)
        changes.set_margin_top(12)
        changes.set_margin_bottom(12)
        changes.set_margin_start(12)
        changes.set_margin_end(12)
        for change in release['changes']:
            row = Gtk.Label(xalign=0, wrap=True, use_markup=True)
            badge = ""
            if index == 0 and 0 <= time.time() - first_seen < 3 * 86400:
                tag = GLib.markup_escape_text(tr("NEW"))
                badge = f' <span foreground="#e53935" weight="bold">{tag}</span>'
            row.set_markup(f"<b>{GLib.markup_escape_text(tr(change['type']))}</b>{badge}  {GLib.markup_escape_text(tr(change['text']))}")
            changes.append(row)
        card.set_child(changes)
        cards.append(card)
    scroll.set_child(cards)
    outer.append(scroll)
    close = Gtk.Button(label=tr("Close"), halign=Gtk.Align.END)
    close.connect("clicked", lambda *_: dialog.close())
    outer.append(close)
    dialog.set_child(outer)
    dialog.present()

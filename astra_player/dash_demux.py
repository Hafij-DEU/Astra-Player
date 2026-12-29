"""Stream DASH videos in constant memory.

GStreamer has two DASH elements. The old one, `dashdemux`, never frees what has
been played, so a very long video ends up in memory completely. The new one,
`dashdemux2`, keeps about 30 seconds, but refuses to run in `playbin`, which is
not "streams-aware". `parsebin` is, so this wraps one as an ordinary demuxer
that `playbin` accepts.
"""

import gi

gi.require_version("Gst", "1.0")
from gi.repository import Gst  # noqa: E402

NAME = "reeforadashdemux"


class DashDemux(Gst.Bin):
    def __init__(self):
        super().__init__()
        self._pads = {}
        self._count = 0
        parse = Gst.ElementFactory.make("parsebin", None)
        self.add(parse)
        self.add_pad(Gst.GhostPad.new_from_template(
            "sink", parse.get_static_pad("sink"), self.get_pad_template("sink")))
        parse.connect("pad-added", self._added)
        parse.connect("pad-removed", self._removed)
        parse.connect("no-more-pads", lambda _parse: self.no_more_pads())

    def _added(self, _parse, pad):
        ghost = Gst.GhostPad.new_from_template(f"src_{self._count}", pad, self.get_pad_template("src_%u"))
        self._count += 1
        self._pads[pad.get_name()] = ghost
        ghost.set_active(True)
        self.add_pad(ghost)

    def _removed(self, _parse, pad):
        ghost = self._pads.pop(pad.get_name(), None)
        if ghost is not None:
            self.remove_pad(ghost)


def register():
    """Make playbin use it. Returns False when this GStreamer has no dashdemux2 (before 1.22)."""
    new = Gst.ElementFactory.find("dashdemux2")
    if new is None or Gst.ElementFactory.find("parsebin") is None:
        return False
    if Gst.ElementFactory.find(NAME) is None:
        DashDemux.set_metadata("DASH demuxer", "Codec/Demuxer", "Streams DASH in constant memory", "Hafij-DEU")
        DashDemux.add_pad_template(Gst.PadTemplate.new(
            "sink", Gst.PadDirection.SINK, Gst.PadPresence.ALWAYS, Gst.Caps.from_string("application/dash+xml")))
        DashDemux.add_pad_template(Gst.PadTemplate.new(
            "src_%u", Gst.PadDirection.SRC, Gst.PadPresence.SOMETIMES, Gst.Caps.new_any()))
        Gst.Element.register(None, NAME, Gst.Rank.PRIMARY + 1, DashDemux)
    # The order matters: parsebin must find dashdemux2 first, or it would nest this element in itself.
    new.set_rank(Gst.Rank.PRIMARY + 2)
    return True

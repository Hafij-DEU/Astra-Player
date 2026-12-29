"""Playback engine: a GStreamer playbin with Astra's video and audio filter chains.

Video: decoder -> playsink subtitle overlay -> video-sink bin
       [glupload ! glcolorconvert ! glcolorbalance ! glvideoflip ! glshader ! glsinkbin(gtk4paintablesink)]
                                                  (GL path, used when GTK has a GL context)
       decoder -> [videobalance ! videoflip] -> gtk4paintablesink   (software fallback)
Audio: decoder -> [scaletempo ! audioconvert ! equalizer-10bands ! audioconvert] -> autoaudiosink
"""

import time

import gi

gi.require_version("Gst", "1.0")
gi.require_version("GstPbutils", "1.0")
from gi.repository import GLib, GObject, Gst, GstPbutils  # noqa: E402

from . import dash_demux, system  # noqa: E402
from .shaders import PASSTHROUGH  # noqa: E402

Gst.init(None)
dash_demux.register()
if system.WINDOWS:
    # Without a sound device this old sink stops playback with an error. Without it, autoaudiosink
    # finds no sink that works and plays the video silently.
    _waveform = Gst.Registry.get().lookup_feature("waveformsink")
    if _waveform is not None:
        _waveform.set_rank(Gst.Rank.NONE)

SECOND = Gst.SECOND

# GstPlayFlags
FLAG_VIDEO = 1 << 0
FLAG_AUDIO = 1 << 1
FLAG_TEXT = 1 << 2
FLAG_VIS = 1 << 3
FLAG_SOFT_VOLUME = 1 << 4
FLAG_DEINTERLACE = 1 << 9
DEFAULT_FLAGS = FLAG_VIDEO | FLAG_AUDIO | FLAG_TEXT | FLAG_SOFT_VOLUME | FLAG_DEINTERLACE

FLIP_METHODS = [
    ("Automatic (from file)", "automatic"),
    ("No rotation", "none"),
    ("Rotate 90° right", "clockwise"),
    ("Rotate 180°", "rotate-180"),
    ("Rotate 90° left", "counterclockwise"),
    ("Mirror horizontally", "horizontal-flip"),
    ("Flip vertically", "vertical-flip"),
]

EQ_FREQS = ["29", "59", "119", "237", "474", "947", "1.9k", "3.8k", "7.5k", "15k"]

EQ_PRESETS = {
    "Flat": [0] * 10,
    "Bass boost": [7, 6, 5, 3, 1, 0, 0, 0, 0, 0],
    "Treble boost": [0, 0, 0, 0, 0, 1, 3, 5, 6, 7],
    "Vocal": [-2, -2, -1, 1, 4, 4, 3, 1, 0, -1],
    "Rock": [5, 4, 2, -1, -2, -1, 2, 4, 5, 5],
    "Pop": [-1, 1, 3, 4, 3, 0, -1, -1, 0, 1],
    "Classical": [4, 3, 2, 1, -1, -1, 0, 2, 3, 4],
    "Live": [-3, 0, 2, 3, 3, 3, 2, 1, 1, 1],
    "Night (soft loud parts)": [-4, -2, 0, 2, 3, 3, 2, 0, -2, -4],
}


def _make(factory, name=None):
    el = Gst.ElementFactory.make(factory, name)
    if el is None:
        raise RuntimeError(f"GStreamer element '{factory}' is missing")
    return el


def _chain_bin(name, elements):
    """Link elements in order inside a bin with ghost sink/src pads."""
    b = Gst.Bin.new(name)
    for el in elements:
        b.add(el)
    for a, c in zip(elements, elements[1:]):
        if not a.link(c):
            raise RuntimeError(f"cannot link {a.get_name()} to {c.get_name()}")
    b.add_pad(Gst.GhostPad.new("sink", elements[0].get_static_pad("sink")))
    src = elements[-1].get_static_pad("src")
    if src is not None:
        b.add_pad(Gst.GhostPad.new("src", src))
    return b


def _gl_rgba_caps():
    """Pin the chain to RGBA textures; otherwise glupload may pass DMABuf through untouched."""
    caps = _make("capsfilter")
    caps.set_property("caps", Gst.Caps.from_string("video/x-raw(memory:GLMemory),format=RGBA"))
    return caps


HARDWARE_PREFIXES = ("d3d11", "d3d12", "nv", "qsv", "amf") if system.WINDOWS else ("va", "nv", "v4l2")
_own_ranks = {}


def set_hardware_decoding(enabled):
    """Rank VA-API decoders up or out so decodebin picks or skips them.

    On Windows the Direct3D and NVIDIA decoders keep the rank GStreamer gives them.
    """
    registry = Gst.Registry.get()
    for feature in registry.get_feature_list(Gst.ElementFactory):
        name = feature.get_name()
        if name.startswith(HARDWARE_PREFIXES) and "dec" in name and \
                "Decoder" in (feature.get_metadata("klass") or ""):
            rank = _own_ranks.setdefault(name, feature.get_rank()) if system.WINDOWS else Gst.Rank.PRIMARY + 1
            feature.set_rank(rank if enabled else Gst.Rank.NONE)


class Engine(GObject.Object):
    __gsignals__ = {
        "state-changed": (GObject.SignalFlags.RUN_FIRST, None, (bool,)),
        "eos": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "error": (GObject.SignalFlags.RUN_FIRST, None, (str,)),
        "loaded": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "tags-changed": (GObject.SignalFlags.RUN_FIRST, None, ()),
        "buffering": (GObject.SignalFlags.RUN_FIRST, None, (int,)),
    }

    def __init__(self):
        super().__init__()
        self.playbin = _make("playbin", "astra")
        self.playbin.set_property("flags", DEFAULT_FLAGS)

        self.gtksink = _make("gtk4paintablesink")
        self.paintable = self.gtksink.get_property("paintable")
        # On Windows the OpenGL chain ends the program when a video starts, so it is not used there.
        self.gl = not system.WINDOWS and self.paintable.find_property("gl-context") is not None \
            and self.paintable.get_property("gl-context") is not None

        if self.gl:
            # The GL chain lives inside the video sink, after playsink's own subtitle
            # overlay, so text, ASS and bitmap subtitles are burned in before upload.
            glsink = _make("glsinkbin")
            glsink.set_property("sink", self.gtksink)
            self.balance = _make("glcolorbalance")
            self.flip = _make("glvideoflip")
            self.shader = _make("glshader")
            self.shader.set_property("fragment", PASSTHROUGH)
            # playbin asks the sink which memory decoders may output. Answer "system
            # memory": the subtitle overlay in front of the sink cannot read DMABuf.
            sysmem = _make("capsfilter")
            sysmem.set_property("caps", Gst.Caps.from_string("video/x-raw"))
            sink = _chain_bin("astra-video-sink", [
                sysmem, _make("glupload"), _make("glcolorconvert"), _gl_rgba_caps(),
                self.balance, self.flip, self.shader, glsink,
            ])
            vfilter = None
        else:
            sink = self.gtksink
            self.balance = _make("videobalance")
            self.flip = _make("videoflip")
            self.shader = None
            # Direct3D decoders must hand over plain memory, which these elements can work on.
            sysmem = _make("capsfilter")
            sysmem.set_property("caps", Gst.Caps.from_string("video/x-raw"))
            vfilter = _chain_bin("astra-video", [sysmem, self.balance, self.flip, _make("videoconvert")])
        Gst.util_set_object_arg(self.flip, "method", "automatic")
        self.playbin.set_property("video-sink", sink)
        if vfilter is not None:
            self.playbin.set_property("video-filter", vfilter)

        self.equalizer = _make("equalizer-10bands")
        self._before_tempo, self._tempo, self._after_tempo = (
            _make("identity"), _make("scaletempo"), _make("audioconvert"))
        self._tempo_caps = None
        self._before_tempo.get_static_pad("src").add_probe(
            Gst.PadProbeType.EVENT_DOWNSTREAM, self._renew_tempo)
        # Not playbin's mute: the sound server remembers that one for the whole app.
        self._silencer = _make("volume")
        afilter = _chain_bin("astra-audio", [
            self._before_tempo, self._tempo, self._after_tempo, self.equalizer, _make("audioconvert"),
            self._silencer,
        ])
        self.playbin.set_property("audio-filter", afilter)

        vis = Gst.ElementFactory.make("goom") or Gst.ElementFactory.make("wavescope")
        if vis is not None:
            self.playbin.set_property("vis-plugin", vis)

        # Subtitle look: playsink creates textoverlay elements on demand; style each one.
        self._text_overlays = []
        self.sub_style = {"style": "modern", "color": "white", "ypos": 0.93}
        self.playbin.connect("deep-element-added", self._on_element_added)

        bus = self.playbin.get_bus()
        bus.add_signal_watch()
        bus.connect("message", self._on_message)

        self.uri = None
        self.rate = 1.0
        self.playing = False
        self.tags = {}
        self.chapters = []
        self._pending_seek = None
        self._pending_play = True
        self._seek_target = None  # where a running jump goes
        self._seek_since = 0.0
        self._seek_again = False
        self._loaded = False
        self._buffering = False
        self._suburi = None
        self._external_audio = False  # suburi carries the audio of a web video
        self._start = 0.0
        self.hw_fallback = False

    # ---------------------------------------------------------------- loading

    def load(self, uri, suburi=None, start=0.0, play=True, external_audio=False):
        """Play `uri`. With external_audio, `suburi` is a separate audio stream
        (YouTube serves video and audio apart) instead of a subtitle file."""
        self.playbin.set_state(Gst.State.NULL)
        self._text_overlays = []
        self.uri = uri
        self._suburi = suburi
        self._external_audio = bool(external_audio and suburi)
        self._start = start or 0.0
        self.tags = {}
        self.chapters = []
        self._loaded = False
        self._seek_target = None
        self._pending_seek = start if start and start > 0 else None
        self._pending_play = play
        self.playbin.set_property("uri", uri)
        self.playbin.set_property("suburi", suburi)
        self.playbin.set_state(Gst.State.PAUSED)

    def reload(self, suburi=None):
        """Restart the current media at the same spot, e.g. after adding a subtitle file."""
        if not self.uri:
            return
        pos = self.position() or 0.0
        if self._external_audio:
            suburi = self._suburi  # the slot holds the audio; keep it
        self.load(self.uri, suburi=suburi, start=pos, play=self.playing,
                  external_audio=self._external_audio)

    @property
    def loaded(self):
        return self._loaded

    @property
    def external_audio(self):
        return self._external_audio

    def stop(self):
        self.playbin.set_state(Gst.State.NULL)
        self.uri = None
        self._loaded = False
        self._seek_target = None
        self._set_playing(False)

    def shutdown(self):
        self.playbin.set_state(Gst.State.NULL)
        self.playbin.get_bus().remove_signal_watch()

    # --------------------------------------------------------------- transport

    def play(self):
        if self.uri:
            self.playbin.set_state(Gst.State.PLAYING)

    def pause(self):
        if self.uri:
            self.playbin.set_state(Gst.State.PAUSED)

    def toggle(self):
        if self.playing:
            self.pause()
        else:
            self.play()

    def position(self):
        if self._seek_target is not None and time.monotonic() - self._seek_since < 15:
            return self._seek_target  # on its way there
        ok, pos = self.playbin.query_position(Gst.Format.TIME)
        return pos / SECOND if ok and pos >= 0 else None

    def duration(self):
        ok, dur = self.playbin.query_duration(Gst.Format.TIME)
        return dur / SECOND if ok and dur > 0 else None

    def seekable(self):
        q = Gst.Query.new_seeking(Gst.Format.TIME)
        if self.playbin.query(q):
            return q.parse_seeking()[1]
        return False

    def seek(self, seconds):
        """Jump to exactly `seconds`. Jumping to the nearest keyframe is quicker, but those can
        be half a minute apart: a small step forward then ended up behind the old place."""
        if not self.uri:
            return
        dur = self.duration()
        seconds = max(0.0, seconds if dur is None else min(seconds, max(dur - 0.05, 0)))
        if not self._loaded:
            self._pending_seek = seconds
            return
        if self._external_audio:
            # A seek in place leaves the second source silent for many seconds;
            # starting fresh at the new spot brings video and audio back at once.
            self.load(self.uri, self._suburi, start=seconds, play=self.playing, external_audio=True)
            return
        if self._seek_target is not None and time.monotonic() - self._seek_since < 3:
            self._seek_target = seconds  # dragging the slider: go there when this jump is done
            self._seek_again = True
            return
        self._jump(seconds)

    def _jump(self, seconds):
        self._seek_target, self._seek_since, self._seek_again = seconds, time.monotonic(), False
        if not self.playbin.seek(self.rate, Gst.Format.TIME, Gst.SeekFlags.FLUSH | Gst.SeekFlags.ACCURATE,
                                 Gst.SeekType.SET, int(seconds * SECOND), Gst.SeekType.NONE, -1):
            self._seek_target = None

    def _jump_done(self):
        """The last jump has arrived; make the next one if the user moved on meanwhile."""
        if self._seek_target is not None and self._seek_again:
            self._jump(self._seek_target)
        else:
            self._seek_target = None

    def seek_relative(self, delta):
        pos = self.position()
        if pos is not None:
            self.seek(pos + delta)

    def _renew_tempo(self, _pad, info):
        """A new scaletempo for sound of another format.

        It keeps queued sound of the old format, even through NULL, and copies it with
        the sizes of the new one: at 2x speed the next file could crash the player.
        Runs in the streaming thread, before the new format reaches the element.
        """
        event = info.get_event()
        if event is None or event.type != Gst.EventType.CAPS:
            return Gst.PadProbeReturn.OK
        caps = event.parse_caps()
        old, before = self._tempo, self._tempo_caps
        self._tempo_caps = caps.copy()
        if before is None or before.is_equal(caps):
            return Gst.PadProbeReturn.OK
        parent = old.get_parent()
        self._before_tempo.unlink(old)
        old.unlink(self._after_tempo)
        parent.remove(old)
        old.set_state(Gst.State.NULL)
        self._tempo = _make("scaletempo")
        parent.add(self._tempo)
        self._tempo.link(self._after_tempo)
        self._tempo.sync_state_with_parent()
        self._before_tempo.link(self._tempo)
        return Gst.PadProbeReturn.OK

    def set_rate(self, rate):
        self.rate = max(0.1, min(rate, 8.0))
        pos = self.position()
        if pos is not None and self._loaded:
            self.seek(pos)
        return self.rate

    def frame_step(self, forward=True):
        if not self.uri:
            return
        self.pause()
        if forward:
            self.playbin.send_event(Gst.Event.new_step(Gst.Format.BUFFERS, 1, 1.0, True, False))
        else:
            pos = self.position()
            if pos is not None:
                self.seek(max(0.0, pos - 1.0 / self.framerate()))

    def framerate(self):
        pad = self.playbin.emit("get-video-pad", 0)
        caps = pad.get_current_caps() if pad else None
        if caps:
            ok, num, den = caps.get_structure(0).get_fraction("framerate")
            if ok and num > 0 and den > 0:
                return num / den
        return 25.0

    def video_size(self):
        pad = self.playbin.emit("get-video-pad", 0)
        caps = pad.get_current_caps() if pad else None
        if caps:
            s = caps.get_structure(0)
            ok_w, w = s.get_int("width")
            ok_h, h = s.get_int("height")
            if ok_w and ok_h:
                return w, h
        return None

    def has_video(self):
        return self.playbin.get_property("n-video") > 0

    # ------------------------------------------------------------------ audio

    @property
    def volume(self):
        return self.playbin.get_property("volume")

    @volume.setter
    def volume(self, value):
        self.playbin.set_property("volume", max(0.0, min(value, 2.0)))

    @property
    def mute(self):
        return self.playbin.get_property("mute")

    @mute.setter
    def mute(self, value):
        self.playbin.set_property("mute", bool(value))

    @property
    def silenced(self):
        """True while another player has the sound. Separate from the user's own mute."""
        return self._silencer.get_property("mute")

    @silenced.setter
    def silenced(self, value):
        self._silencer.set_property("mute", bool(value))

    def set_eq(self, bands, enabled=True):
        for i, gain in enumerate(bands):
            self.equalizer.set_property(f"band{i}", float(gain) if enabled else 0.0)

    @property
    def audio_delay(self):
        return self.playbin.get_property("av-offset") / SECOND

    @audio_delay.setter
    def audio_delay(self, seconds):
        self.playbin.set_property("av-offset", int(seconds * SECOND))

    def set_visualization(self, enabled):
        self._set_flag(FLAG_VIS, enabled)

    # ---------------------------------------------------------------- tracks

    def _tracks(self, kind):
        n = self.playbin.get_property(f"n-{kind}")
        out = []
        for i in range(n):
            tags = self.playbin.emit(f"get-{kind}-tags", i)
            label = f"Track {i + 1}"
            if tags:
                parts = []
                for tag in (Gst.TAG_TITLE, Gst.TAG_LANGUAGE_NAME, Gst.TAG_LANGUAGE_CODE,
                            Gst.TAG_AUDIO_CODEC if kind == "audio" else Gst.TAG_SUBTITLE_CODEC,
                            Gst.TAG_VIDEO_CODEC if kind == "video" else None):
                    if tag is None:
                        continue
                    ok, val = tags.get_string(tag)
                    if ok and val and val not in parts:
                        parts.append(val)
                if parts:
                    label += " - " + ", ".join(parts)
            out.append(label)
        return out

    def audio_tracks(self):
        return self._tracks("audio")

    def subtitle_tracks(self):
        return self._tracks("text")

    @property
    def current_audio(self):
        return self.playbin.get_property("current-audio")

    @current_audio.setter
    def current_audio(self, idx):
        self.playbin.set_property("current-audio", idx)

    @property
    def current_subtitle(self):
        return self.playbin.get_property("current-text")

    @current_subtitle.setter
    def current_subtitle(self, idx):
        self.playbin.set_property("current-text", idx)

    @property
    def subtitles_visible(self):
        return bool(self.playbin.get_property("flags") & FLAG_TEXT)

    @subtitles_visible.setter
    def subtitles_visible(self, visible):
        self._set_flag(FLAG_TEXT, visible)

    @property
    def subtitle_delay(self):
        return self.playbin.get_property("text-offset") / SECOND

    @subtitle_delay.setter
    def subtitle_delay(self, seconds):
        self.playbin.set_property("text-offset", int(seconds * SECOND))

    # ------------------------------------------------------------- subtitle look

    SUB_COLORS = {"white": 0xFFFFFFFF, "yellow": 0xFFFFE14D, "cyan": 0xFF7FE9FF}

    def _on_element_added(self, _bin, _sub_bin, element):
        factory = element.get_factory()
        if factory and factory.get_name() == "textoverlay":
            self._text_overlays.append(element)
            GLib.idle_add(lambda: self._style_overlay(element) and False)

    def _style_overlay(self, ov):
        st = self.sub_style
        modern = st["style"] == "modern"
        ov.set_property("shaded-background", modern)
        ov.set_property("shading-value", 150)
        ov.set_property("draw-outline", not modern)
        ov.set_property("draw-shadow", not modern)
        ov.set_property("color", self.SUB_COLORS.get(st["color"], 0xFFFFFFFF))
        Gst.util_set_object_arg(ov, "valignment", "position")
        Gst.util_set_object_arg(ov, "halignment", "center")
        Gst.util_set_object_arg(ov, "line-alignment", "center")
        ov.set_property("ypos", max(0.03, min(st["ypos"], 1.0)))
        ov.set_property("xpad", 24)

    def set_subtitle_style(self, **changes):
        self.sub_style.update(changes)
        for ov in list(self._text_overlays):
            try:
                self._style_overlay(ov)
            except TypeError:
                self._text_overlays.remove(ov)

    def set_subtitle_font(self, desc):
        self.playbin.set_property("subtitle-font-desc", desc)

    def _set_flag(self, flag, on):
        flags = self.playbin.get_property("flags")
        flags = (flags | flag) if on else (flags & ~flag)
        self.playbin.set_property("flags", flags)

    # ----------------------------------------------------------------- video

    def set_color(self, brightness=0.0, contrast=1.0, saturation=1.0, hue=0.0):
        self.balance.set_property("brightness", brightness)
        self.balance.set_property("contrast", contrast)
        self.balance.set_property("saturation", saturation)
        self.balance.set_property("hue", hue)

    def set_flip(self, method):
        Gst.util_set_object_arg(self.flip, "method", method)

    def set_shader(self, source):
        if self.shader is None:
            return False
        self.shader.set_property("fragment", source or PASSTHROUGH)
        self.shader.set_property("update-shader", True)
        return True

    # ------------------------------------------------------------------- bus

    def _set_playing(self, playing):
        if playing != self.playing:
            self.playing = playing
            self.emit("state-changed", playing)

    def _on_message(self, bus, msg):
        t = msg.type
        if t == Gst.MessageType.STATE_CHANGED and msg.src is self.playbin:
            _old, new, _pending = msg.parse_state_changed()
            self._set_playing(new == Gst.State.PLAYING)
        elif t == Gst.MessageType.ASYNC_DONE:
            if not self._loaded:
                self._loaded = True
                if self._pending_seek is not None or self.rate != 1.0:
                    target = self._pending_seek or 0.0
                    self._pending_seek = None
                    self._jump(target)
                if self._pending_play:
                    self.playbin.set_state(Gst.State.PLAYING)
                self.emit("loaded")
            else:
                self._jump_done()
        elif t == Gst.MessageType.EOS:
            self._seek_target = None
            self.emit("eos")
        elif t == Gst.MessageType.ERROR:
            err, debug = msg.parse_error()
            if not self._loaded and "not-negotiated" in (debug or "") and not self.hw_fallback:
                # Some VA-API drivers cannot hand frames to this display; decode in software.
                set_hardware_decoding(False)
                self.hw_fallback = True
                GLib.idle_add(lambda: self.load(self.uri, self._suburi, self._start, self._pending_play,
                                                self._external_audio) and False)
                return
            self.playbin.set_state(Gst.State.NULL)
            self._set_playing(False)
            self.emit("error", err.message)
        elif t == Gst.MessageType.ELEMENT and GstPbutils.is_missing_plugin_message(msg):
            desc = GstPbutils.missing_plugin_message_get_description(msg)
            self.emit("error", f"Missing decoder: {desc}")
        elif t == Gst.MessageType.TAG:
            self._merge_tags(msg.parse_tag())
        elif t == Gst.MessageType.TOC:
            toc, _updated = msg.parse_toc()
            self._read_toc(toc)
        elif t == Gst.MessageType.BUFFERING:
            pct = msg.parse_buffering()
            # A local .mpd only lists web streams, so it buffers like one.
            if self.uri and (not self.uri.startswith("file:") or self.uri.endswith(".mpd")):
                if pct < 100 and self.playing and not self._buffering:
                    self._buffering = True
                    self.playbin.set_state(Gst.State.PAUSED)
                elif pct >= 100 and self._buffering:
                    self._buffering = False
                    self.playbin.set_state(Gst.State.PLAYING)
                self.emit("buffering", pct)

    def _merge_tags(self, taglist):
        changed = False
        for tag in (Gst.TAG_TITLE, Gst.TAG_ARTIST, Gst.TAG_ALBUM):
            ok, val = taglist.get_string(tag)
            if ok and val and self.tags.get(tag) != val:
                self.tags[tag] = val
                changed = True
        if "image" not in self.tags:
            for tag in (Gst.TAG_IMAGE, Gst.TAG_PREVIEW_IMAGE):
                ok, sample = taglist.get_sample(tag)
                if ok and sample:
                    buf = sample.get_buffer()
                    ok, info = buf.map(Gst.MapFlags.READ)
                    if ok:
                        self.tags["image"] = bytes(info.data)
                        buf.unmap(info)
                        changed = True
                        break
        if changed:
            self.emit("tags-changed")

    def _read_toc(self, toc):
        chapters = []

        def walk(entries):
            for entry in entries:
                if entry.get_entry_type() == Gst.TocEntryType.CHAPTER:
                    ok, start, _stop = entry.get_start_stop_times()
                    title = None
                    tags = entry.get_tags()
                    if tags:
                        ok_t, title = tags.get_string(Gst.TAG_TITLE)
                    if ok:
                        chapters.append((start / SECOND, title or f"Chapter {len(chapters) + 1}"))
                walk(entry.get_sub_entries())

        walk(toc.get_entries())
        self.chapters = sorted(chapters)


def discover(uri, callback):
    """Collect media info off the main loop; calls callback(text) on the main loop."""
    import threading

    def worker():
        try:
            disc = GstPbutils.Discoverer.new(10 * SECOND)
            info = disc.discover_uri(uri)
            text = format_info(info)
        except GLib.Error as exc:
            text = f"Could not read media info:\n{exc.message}"
        GLib.idle_add(callback, text)

    threading.Thread(target=worker, daemon=True).start()


def format_info(info):
    lines = [f"URI: {info.get_uri()}"]
    dur = info.get_duration()
    if dur and dur > 0:
        s = dur // SECOND
        lines.append(f"Duration: {s // 3600}:{s // 60 % 60:02}:{s % 60:02}")
    lines.append(f"Seekable: {'yes' if info.get_seekable() else 'no'}")
    tags = info.get_tags()
    if tags:
        for tag, label in ((Gst.TAG_TITLE, "Title"), (Gst.TAG_ARTIST, "Artist"),
                           (Gst.TAG_ALBUM, "Album"), (Gst.TAG_CONTAINER_FORMAT, "Container")):
            ok, val = tags.get_string(tag)
            if ok:
                lines.append(f"{label}: {val}")
        ok, br = tags.get_uint(Gst.TAG_BITRATE)
        if ok:
            lines.append(f"Overall bitrate: {br // 1000} kb/s")
    for i, v in enumerate(info.get_video_streams()):
        num, den = v.get_framerate_num(), v.get_framerate_denom()
        fps = f"{num / den:.3f} fps" if num and den else "variable fps"
        lines += ["", f"Video #{i + 1}",
                  f"  Codec: {GstPbutils.pb_utils_get_codec_description(v.get_caps())}",
                  f"  Size: {v.get_width()} x {v.get_height()}",
                  f"  Frame rate: {fps}",
                  f"  Bit depth: {v.get_depth() or 'n/a'}",
                  f"  Interlaced: {'yes' if v.is_interlaced() else 'no'}"]
        if v.get_bitrate():
            lines.append(f"  Bitrate: {v.get_bitrate() // 1000} kb/s")
    for i, a in enumerate(info.get_audio_streams()):
        lines += ["", f"Audio #{i + 1}",
                  f"  Codec: {GstPbutils.pb_utils_get_codec_description(a.get_caps())}",
                  f"  Channels: {a.get_channels()}",
                  f"  Sample rate: {a.get_sample_rate()} Hz",
                  f"  Language: {a.get_language() or 'n/a'}"]
        if a.get_bitrate():
            lines.append(f"  Bitrate: {a.get_bitrate() // 1000} kb/s")
    for i, s in enumerate(info.get_subtitle_streams()):
        lines += ["", f"Subtitle #{i + 1}",
                  f"  Format: {GstPbutils.pb_utils_get_codec_description(s.get_caps())}",
                  f"  Language: {s.get_language() or 'n/a'}"]
    return "\n".join(lines)
